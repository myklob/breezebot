"""Everything that talks to the outside world to feed the engine.

- `weather`  hourly forecast (National Weather Service)
- `aqi`      air quality (AirNow, PurpleAir, Open-Meteo)
- `indoor`   the indoor temperature (manual, sensor file, Nest, BLE)
- `geocode`  street address to coordinates (US Census)

Each module defines a small abstract interface plus its implementations,
so the engine never sees a URL and tests never touch the network.
"""
