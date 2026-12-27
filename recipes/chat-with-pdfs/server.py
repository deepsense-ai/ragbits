"""{{name}}: a chat that reads the PDFs attached to it.

Run it with `ragbits up`, or directly with `uv run server.py`.
"""

from __future__ import annotations

import rb2
from agent import agent
from config import config
from rb2.web import WebChannel

import extensions

MB = 1024 * 1024

app = rb2.create_app()
# add_agent hands accepted files to Pydantic AI together with the message text.
app.add_agent(agent, name="{{name}}")
app.set_app_config(config)
app.configure(rb2.load_extensions(extensions))

# Uploads are off until this call. The server refuses anything outside these limits before the
# model is called, and the composer reads the same limits and refuses the file first.
app.set_uploads(
    True,
    allowed_mime_types=["application/pdf"],
    max_count=5,  # files in one message
    max_bytes=10 * MB,  # one file
    max_total_bytes=20 * MB,  # all files in one message
)

app.add_channel(
    WebChannel()
    .set_frontend(config.server.frontend_dist)
    .set_welcome(title=config.welcome.title, message=config.welcome.message)
    .set_conversation_starters(config.welcome.conversation_starters)
)


if __name__ == "__main__":
    app.run()
