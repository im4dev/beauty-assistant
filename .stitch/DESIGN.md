---
name: Agendita
colorMode: LIGHT
headlineFont: Fraunces
bodyFont: Plus Jakarta Sans
labelFont: Plus Jakarta Sans
roundness: ROUND_TWELVE
customColor: "#4a2545"
primary: "#4a2545"
secondary: "#d98c8c"
tertiary: "#e7dcef"
neutral: "#2a1f29"
background: "#f8efea"
surface: "#ffffff"
success: "#3c9a6b"
warning: "#d9a24a"
danger: "#c4574f"
---

# Design System: Agendita
**Project ID:** (assigned on creation)

## 1. Visual Theme & Atmosphere
Agendita is a WhatsApp booking assistant for small beauty salons (hair, nails, brows, lashes, barbers) run by 1–5 people. The owner panel should feel warm, calm and boutique — like a well-kept appointment book on a salon counter, not a corporate SaaS dashboard. Airy, soft and friendly, with confident editorial headlines. Medium density: an owner glances at it between clients on a phone or a small laptop, so today's agenda must be readable in two seconds. All copy is in Spanish (Latin American, warm "tú" voice).

## 2. Color Palette & Roles
- **Ciruela (Deep Plum) #4a2545** — primary. Brand wordmark, headlines, primary buttons, active navigation, time labels in the agenda.
- **Ciruela Suave (Soft Plum) #6b3a63** — hover/pressed state of primary, gradient partner in the logo tile.
- **Rosa Palo (Dusty Rose) #d98c8c** — secondary accent. Uppercase kickers, highlighted words in headlines, small emphasis, the logo's calendar rings.
- **Rosa Claro (Blush) #f2c9c4** — soft fills: selected rows, chat-bubble-like highlights, "pending" chips.
- **Crema (Warm Cream) #f8efea** — page background, often with a faint blush radial glow in the top-left and lavender glow in the bottom-right.
- **Lavanda (Pale Lavender) #e7dcef** — stylist name chips/pills and secondary tags.
- **Blanco (Surface White) #ffffff** — cards and table rows, slightly translucent over the cream background.
- **Tinta (Plum Ink) #2a1f29** — body text.
- **Gris Malva (Mauve Grey) #7d6c7a** — secondary text, captions, helper copy.
- **Verde Confirmado #3c9a6b** — confirmed / completed status.
- **Ámbar #d9a24a** — waitlist / pending status.
- **Rojo Teja #c4574f** — cancelled / no-show status, destructive actions.

## 3. Typography Rules
- **Headlines:** Fraunces, bold (700), tight letter-spacing (-0.02em), plum. Large display headline per page (e.g. "Hola, Studio Aurora"), where one or two words may be set in dusty rose for emphasis.
- **Body & UI:** Plus Jakarta Sans 400/500 for text, 600/700 for labels, numbers and buttons.
- **Kickers:** Plus Jakarta Sans 700, uppercase, wide tracking (0.14em), dusty rose, small size — sits above section headlines.
- **Times & metrics:** Plus Jakarta Sans 700 with tabular numerals, plum.

## 4. Component Stylings
- **Buttons:** Fully pill-shaped. Primary: solid plum with white text. Secondary: white with plum text and a hairline plum-tinted border. Ghost text buttons for minor actions.
- **Cards/Containers:** Generously rounded (20–28px), white, no hard borders, very soft diffuse plum-tinted shadow (large blur, low opacity). Agenda rows are individual rounded white cards rather than table lines.
- **Chips/Pills:** Fully rounded. Stylist names on lavender; status chips use a pale tint of the status color with darker text plus a small dot.
- **Inputs/Forms:** White fill, 14px radius, 1px soft mauve border, plum focus ring. Labels in small semibold text above.
- **Logo:** A rounded-square tile (plum background) with a cream speech bubble shaped like a calendar page, two dusty-rose rings on top and a plum checkmark inside; next to it the lowercase wordmark "agendita" in Fraunces bold plum.

## 5. Layout Principles
Mobile-first and responsive. Desktop: slim left sidebar with logo and navigation, a wide main column for today's agenda and a narrower right column for metrics and the waitlist. Mobile: single column with a bottom tab bar. Generous whitespace (24–32px gutters), clear vertical rhythm, content grouped in soft cards over the cream background. No dense data grids; prefer timeline lists.
