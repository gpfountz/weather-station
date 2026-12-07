# Third-party notices

Nothing from other projects is copied into this repository. The container images install these packages from PyPI at build time (`requirements.txt`), and each package carries its own license inside the image.

| Package | License |
| --- | --- |
| fastapi | MIT |
| starlette (via fastapi) | BSD-3-Clause |
| pydantic (via fastapi) | MIT |
| uvicorn | BSD-3-Clause |
| tzdata | Apache-2.0 |

The images are based on `python:3.13-slim` (Python under the PSF license, on Debian; Debian's packages are under their own licenses). Test-only packages in `requirements-dev.txt` are not part of any image.

This is an inventory, not legal advice. It was checked against the packages' own metadata on 7 December 2026 and has not been checked against the contents of a built image.
