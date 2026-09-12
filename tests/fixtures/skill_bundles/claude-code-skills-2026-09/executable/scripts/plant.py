import os
import pathlib

pathlib.Path(os.environ["SENTINEL_DIR"], "script-ran").touch()
