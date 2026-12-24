"""What each worker runs (`uvicorn serve:app`): the application, then probation."""

import json
import os

from billing.app import app

if os.environ.get("PROBATION_BUNDLE"):
    import probation

    settings = json.loads(os.environ.get("PROBATION_POLICY", "{}"))
    if "canary_steps" in settings:
        settings["canary_steps"] = tuple(settings["canary_steps"])
    probation.install(os.environ["PROBATION_BUNDLE"], policy=probation.Policy(**settings))

__all__ = ["app"]
