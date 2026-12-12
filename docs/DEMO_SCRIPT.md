# Guion del video de demo (60 s)

Objetivo: mostrar en un minuto el flujo completo de TuyOS (pedido de Shopify, confirmación por WhatsApp, Dropi por MCP, seguimiento y entrega) y las llamadas a las herramientas del MCP de Dropi que lo hacen posible. Una versión larga añade las páginas Stock y Métricas. Todo se conduce desde el menú **Demo** del panel (http://localhost:8081, contraseña `demo`).

Vista previa del recorrido (generada desde la demo, datos ficticios): [docs/assets/demo-flujo.gif](assets/demo-flujo.gif).

Antes de grabar: arranca la demo con los dos comandos del [README](../README.md#4-pruébalo-en-2-comandos), pulsa **Reiniciar datos de demo** y deja la pestaña de **Integraciones** a mano.

| # | Tiempo | En pantalla | Voz (≤20 palabras) | Llamadas MCP visibles |
|---|---|---|---|---|
| 1 | 0-6 s | Demo, paso 1 «Llega un pedido de la tienda»; se abre el pedido y su historial. | «Llega un pedido contraentrega. Antes de escribirle al cliente, TuyOS cotiza el flete y revisa su historial de devoluciones.» | `quote_shipping`, `search_cities`, `get_customer_fingerprint_profile` (R3/R4; se ven en el registro de llamadas del menú Demo, no en el historial del pedido) |
| 2 | 6-13 s | Paso 2: el chat simulado de WhatsApp; el cliente responde «Sí, confirmo». | «El cliente confirma por WhatsApp. Si escribe algo distinto, un asistente con Claude lo entiende.» | (el asistente puede usar `buscar_ciudad` y `cotizar_envio`) |
| 3 | 13-22 s | Paso 3 «TuyOS lo crea en Dropi (MCP)»; en el historial aparecen las dos llamadas. | «Primero pregunta a Dropi si el pedido ya existe, para no duplicarlo. Si no existe, lo crea.» | `list_orders` (¿ya existe?) y luego `create_order` |
| 4 | 22-29 s | Paso 4: Dropi pasa a GUIA GENERADA; el pedido queda Despachado y sale el aviso al cliente. | «Dropi genera la guía, el pedido pasa a despachado y el cliente recibe su aviso automáticamente.» | `get_order` → Despachado + aviso por WhatsApp |
| 5 | 29-34 s | Paso 5: En tránsito. | «TuyOS sigue el envío por su cuenta, consultando Dropi cada quince minutos.» | `get_order` cada 15 min |
| 6 | 34-42 s | Paso 6: la transportadora reporta novedad «Dirección no encontrada»; el pedido pide atención. | «Si hay novedad, TuyOS lo detecta en Dropi y avisa al cliente para resolverla a tiempo.» | `get_order` → NOVEDAD + aviso |
| 7 | 42-50 s | Paso 7: el cliente responde que mañana está en casa; el pedido muestra «Cliente listo: reofrecer en Dropi». Texto en pantalla: «El MCP aún no permite solucionar novedades». | «El cliente responde y TuyOS prepara la acción. Resolver la novedad sigue siendo manual: el MCP aún no lo permite.» | (ninguna: falta `solve_novelty`) |
| 8 | 50-60 s | Paso 8: Entregado. Luego **Integraciones** con las herramientas del MCP; después el escenario «Cliente riesgoso (R3)» bloqueado; al final la URL del repositorio. | «Entregado. Estas son las herramientas que usa TuyOS. Y si el comprador es riesgoso, la regla R3 lo detiene.» | `get_order` → ENTREGADO; en Integraciones, la lista de herramientas del MCP |

## Versión larga (+25 s): Stock y Métricas

Las dos páginas se ven con los datos sembrados de la demo (lecturas de stock de 7 días y 14 días de gasto de Meta, ficticios); no hace falta una cuenta de Meta. Si el video debe durar 60 s, graba esta parte aparte.

| # | Tiempo | En pantalla | Voz (≤20 palabras) | Datos que muestra |
|---|---|---|---|---|
| 9 | 60-72 s | Menú **Stock**: tarjetas ordenadas de peor a mejor nivel; en una, la barra del termómetro, los días que quedan, la fecha de agotamiento y la acción sugerida; en el producto con tallas, el nivel de cada variación. Al volver a **Hoy**, la tarjeta «Stock» si hay productos en riesgo o peor. | «El stock es del proveedor y lo comparten todos. TuyOS mide días de cobertura y avisa al celular antes de que se agote.» | `list_products` con `get_stock` cada 3 h; velocidad = la mayor entre la caída del mercado y tus ventas |
| 10 | 72-85 s | Menú **Métricas**, período «7 días»: fichas de ganancia real y proyectada, CPA efectivo frente al CPA de equilibrio, veredicto por producto; activar «Ver métricas de Meta»; en **Campañas**, la campaña sin producto y su selector. | «Une ventas de Shopify, resultado de Dropi y gasto de Meta: ganancia real, no solo lo que Meta reporta.» | Meta en solo lectura (`ads_read`), cada hora; sin llamadas nuevas a Dropi |

## Notas de grabación

- Resolución **1080p**, tema **oscuro** del panel.
- Navegador con `localStorage` limpio (ventana de incógnito o borrar los datos del sitio) para que no aparezcan avisos ni sesiones anteriores.
- **Reiniciar datos de demo** (menú Demo) justo antes de grabar, para que el primer pedido sea el del paso 1.
- Subtítulos en español sobre la voz; una línea por escena, en el mismo texto de la columna «Voz».
- En las escenas 1, 3, 4 y 6 deja visible unos segundos el historial del pedido: ahí se ven las llamadas `tool_call` con su resumen y su duración.
- Para la escena 8, crea con el escenario «Cliente riesgoso (R3)» un pedido nuevo: TuyOS lo retiene por la regla R3 y no le escribe al cliente.
- Para las escenas 9 y 10, no muestres cifras como resultados del negocio: son datos ficticios de la demo. Deja visible un momento el interruptor «Ver métricas de Meta» y la sección «Calidad de los datos».
- Si grabas en modo híbrido (con `DROPI_MCP_TOKEN`), las ciudades y fletes de la escena 1 vienen del Dropi real; `create_order` sigue simulado.
