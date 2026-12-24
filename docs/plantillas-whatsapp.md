# Plantillas de WhatsApp

Meta solo entrega mensajes de texto libre si el destinatario escribió al número en las
últimas 24 horas. Los recordatorios, los avisos a estilistas y las ofertas de horario
liberado casi siempre caen fuera de esa ventana, así que necesitan plantillas aprobadas.

Créalas en **WhatsApp Manager → Plantillas de mensajes**, categoría **Utilidad**, idioma
**Español** (`es`). Si cada salón tiene su propia cuenta de WhatsApp Business, hay que
crearlas en cada una con el mismo nombre. Cuando estén aprobadas, pon los nombres en el
`.env` y reinicia:

```
WA_TEMPLATE_LANG=es
WA_TEMPLATE_REMINDER=recordatorio_cita
WA_TEMPLATE_STYLIST=aviso_agenda
WA_TEMPLATE_OFFER=horario_liberado
WA_TEMPLATE_RESCHEDULE=cita_reprogramada
```

Si una variable queda vacía, ese aviso se envía como texto libre (llega solo dentro de la
ventana de 24 h). El código manda los parámetros en el orden de abajo.

## recordatorio_cita (`WA_TEMPLATE_REMINDER`)

Recordatorio al cliente, 24 h y 1 h antes.

> Hola {{1}}, te recordamos tu cita de {{2}} en {{3}} {{4}}. Si necesitas cambiarla o cancelarla, responde a este mensaje.

| | Ejemplo para Meta |
|---|---|
| {{1}} nombre del cliente | María |
| {{2}} servicio | Corte de cabello mujer |
| {{3}} salón | Studio Aurora |
| {{4}} cuándo | mañana a las 15:00 |

## aviso_agenda (`WA_TEMPLATE_STYLIST`)

Avisos al estilista: nueva cita, cancelación, reprogramación y cliente en 30 minutos.

> Aviso de agenda de {{1}}: {{2}}. Cliente: {{3}}. Servicio: {{4}}. Fecha: {{5}}.

| | Ejemplo para Meta |
|---|---|
| {{1}} salón | Studio Aurora |
| {{2}} evento | nueva cita |
| {{3}} cliente | María López |
| {{4}} servicio | Tinte completo |
| {{5}} fecha | 20/11 a las 10:00 |

## horario_liberado (`WA_TEMPLATE_OFFER`)

Oferta de un horario que se liberó, a clientes en lista de espera o con cita flexible
que se puede adelantar. La respuesta "sí" / "no" la procesa el bot como siempre.

> Hola {{1}}, se liberó un horario en {{2}}: {{3}}. ¿Te interesa? Responde SÍ para tomarlo o NO para dejarlo pasar.

| | Ejemplo para Meta |
|---|---|
| {{1}} nombre del cliente | María |
| {{2}} salón | Studio Aurora |
| {{3}} detalle | Corte de cabello mujer con Valeria el 20/11 a las 10:00 |

## cita_reprogramada (`WA_TEMPLATE_RESCHEDULE`)

Aviso al cliente cuando desde el panel se mueve una cita puntual o se desplaza en bloque por atraso. Si la clienta escribió en las últimas 24 h (ventana abierta), se envía texto libre primero; si está fuera de ventana o el texto libre falla, se usa esta plantilla.

> Hola {{1}}, te avisamos que tu cita de {{2}} en {{3}} cambió de {{4}} a {{5}}. Si necesitas otro horario, responde a este mensaje y te ayudamos a ajustarlo.

| | Ejemplo para Meta |
|---|---|
| {{1}} nombre del cliente | María |
| {{2}} servicio | Corte de cabello mujer |
| {{3}} salón | Studio Aurora |
| {{4}} fecha y hora anterior | 24/12 a las 10:00 |
| {{5}} fecha y hora nueva | 24/12 a las 10:30 |
