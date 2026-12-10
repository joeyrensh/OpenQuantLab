"""Keep the existing production command while serving the ASGI app."""

import uvicorn

from finance.dashreport.app import server


if __name__ == "__main__":
    uvicorn.run(server, host="0.0.0.0", port=80, ws_max_size=10 * 1024 * 1024)
