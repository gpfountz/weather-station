# Third-party notices

Nothing from other projects is copied into this repository. The container images install these packages from PyPI at build time, at the exact versions and hashes in `requirements.txt` (the lock built from `requirements.in`), and each package carries its own license inside the image.

| Package | License |
| --- | --- |
| fastapi | MIT |
| starlette (via fastapi) | BSD-3-Clause |
| pydantic, pydantic-core (via fastapi) | MIT |
| annotated-doc, annotated-types, typing-inspection (via fastapi/pydantic) | MIT |
| typing-extensions (via fastapi/pydantic) | PSF-2.0 |
| anyio (via starlette) | MIT |
| idna (via anyio) | BSD-3-Clause |
| opentelemetry-api (via fastapi) | Apache-2.0 |
| uvicorn | BSD-3-Clause |
| click, h11 (via uvicorn) | BSD-3-Clause, MIT |
| tzdata | Apache-2.0 |
| mcp, mcp-types | MIT |
| httpx2 (via mcp) | BSD-3-Clause AND MIT |
| httpcore2 (via httpx2) | BSD-3-Clause |
| jsonschema, jsonschema-specifications, referencing, rpds-py, attrs (via mcp) | MIT |
| pyjwt (via mcp) | MIT |
| cryptography (via mcp/pyjwt) | Apache-2.0 OR BSD-3-Clause |
| cffi, pycparser (via cryptography) | MIT-0, BSD-3-Clause |
| python-multipart (via mcp) | Apache-2.0 |
| sse-starlette (via mcp) | BSD-3-Clause |
| truststore (via httpx2) | MIT |

The images are based on `python:3.15-slim` (Python under the PSF license, on Debian; Debian's packages are under their own licenses). Test-only packages in `requirements-dev.txt` are not part of any image.

This is an inventory, not legal advice. It was checked against the packages' own metadata on 19 December 2026 and has not been checked against the contents of a built image.
