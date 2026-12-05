import os
from pathlib import Path

DEFAULT_CACHE = Path(os.environ.get('SERVING_SIM_CACHE', Path.home() / '.cache/serving-sim'))
