---
name: weather-lookup
description: Look up current weather or a forecast for a place. Use when the user asks about weather, temperature, rain, or a forecast.
allowed-tools: WebFetch
metadata:
  hollow-requires: "network_available"
  hollow-triggers: "\\b(weather|forecast|temperature|rain)\\b"
---

# Weather lookup

Gate: `network_available` (on failure the skill is denied and you carry on without it).

1. Fetch `https://wttr.in/<place>?format=3` with WebFetch (URL-encode the place).
2. Report the line it returns, plus one sentence of plain-language advice.
