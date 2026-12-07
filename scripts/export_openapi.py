"""Print the OpenAPI schema of the FastAPI app to stdout, in the form docs/openapi.json keeps.

Run it from the backend directory:
    python ../scripts/export_openapi.py > ../docs/openapi.json
The test tests/test_openapi_docs.py fails when docs/openapi.json is out of date.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))

from app.main import app  # noqa: E402

sys.stdout.write(json.dumps(app.openapi(), indent=2, ensure_ascii=False, sort_keys=True) + "\n")
