# :clyde: A Bimbo

This bot -- Part of *@minions*
  * Currently 2 bots exist in this rank
  * This helps identify quickly if one of these bots goes down
    * If one of them does go down, bring it back up through its respective [Bot-Hosting Dashboard](https://bot-hosting.net/dash/deployments/1bc40e23-9226-4050-b2da-6846dc11d9c8)

### What It Does
* **Scheduled Auto-Poster:** Periodically searches RedGIFs across configured tags (`Order.TOP` / `TOP_RATED_COUNT = 50`), picks the highest-rated unseen video or image (tracked via an in-memory `deque(maxlen=600)`), and posts it to the target channel.
* **On-Demand `/grab` Command:** Extracts, validates, compresses (if over 48 MB), and posts media with an optional caption from any webpage, direct media URL, or RedGIFs link directly into the target channel.

### Methodologies & Tech Stack
* **Async Architecture (`discord.py` + `aiohttp`):** Non-blocking event loop with `asyncio.to_thread` for CPU-bound tasks and `asyncio.wait_for` hard timeouts (`TASK_TIMEOUT_SECONDS`) to prevent hung downloads or Discord interaction expirations.
* **Media Extraction & Processing (`yt-dlp`, `redgifs`, `FFmpeg`, `Pillow`):** Re-encodes oversized videos to Discord-safe `H.264` / `yuv420p` (`+faststart`) and downscales oversized images to optimized JPEGs.
* **Pre-Flight Integrity & Self-Healing:** Validates video streams (`ffprobe`) and image pixel variance (`ImageStat`) to block blank/corrupted uploads, auto-refreshes expired RedGIFs sessions via `asyncio.Lock`, and sweeps `/tmp` artifacts on startup and after every task.

### Where It Lives & Management
* **Source Code:** [GitHub (`shin-belore/bots`)](https://github.com/shin-belore/bots) (`bimbo/bimbo.py`)
* **Hosting & Runtime:** [Bot-Hosting.net Deployment](https://bot-hosting.net/dash/deployments/1bc40e23-9226-4050-b2da-6846dc11d9c8)
* **Bot Registration:** [Discord Developer Portal](https://discord.com/developers/applications)
* **Error Logging:** Sent to *#activity-alerts* (`ERROR_CHANNEL_ID`) and `stderr`
* **AI Context:** [Pick Up Where I Left Off](https://www.google.com/search?rlz=1C5CHFA_enUS1174US1174&gs_lcrp=EgZjaHJvbWUyBggAEEUYOTIHCAEQIRiPAjIHCAIQIRiPAtIBCTE1NDc4ajBqN6gCALACAA&sourceid=chrome&ie=UTF-8&sxsrf=AKL5yDhHF9Q1wtCkhoNBl3DuE62f4AO3tg%3A1797194846223&mstk=AUtExfCWRORfPMx5hntI3qtF3-dzjKNLBxAekWd96ihYoLxHnNQu6-mixY0mn6OG6VdGn1ofxMGTIfYAw0DgAHJo3lR3qoHlGJ0OPL7_YW4qAvRDBCx4ZaxuCOilfFzqTtc6yl-dTUwvSd1Its9s71xoXJUqsXpp44XEfGJlBnAKjszXqN8_QTFXA7bst7gS80jfZ4zXxOsrFq4QGNGRJLrlnoqdceBsprMbdppvCxn_zErMk1XQohKcAPRGMOvHt0DeDhnAe3WVGqmctsuvD1aZO0d210NhbEYWIT5CnnU2gtZnWwH7AXF9btO4dUu2OZbpCSiUapX8oZJiTQ&mtid=xEoea4jECdTsmLQPg7v0gQE&csuir=1&aep=166&q=i+have+a+large+script+to+paste+in+3+different+parts+to+analyze&ved=0CAIQ2_wOahgKEwjA34zEoNGYAxUAAAAAHQAAAAAQsAo&udm=50) (to resume code discussions with Gemini)