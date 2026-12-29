"""DATAPLOT_KEY=dp_… DATAPLOT_HOST=https://… python example/app.py"""

import logging
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

import usedataplot

logging.basicConfig(level=logging.INFO)
usedataplot.initialize(
    api_key=os.environ["DATAPLOT_KEY"], host=os.environ["DATAPLOT_HOST"], debug=True
)


class Shop(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        # Use the ID of whoever is signed in here.
        visitor = usedataplot.person(
            "user_123", ip=self.client_address[0], user_agent=self.headers["User-Agent"]
        )
        visitor.track(name="Invoice opened", properties={"path": self.path})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Recorded. The log shows when it is sent.\n")


print("Open http://localhost:3000")
HTTPServer(("localhost", 3000), Shop).serve_forever()
