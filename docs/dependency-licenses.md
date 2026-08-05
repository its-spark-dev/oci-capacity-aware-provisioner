# Dependency licence review

This project is MIT licensed. Every dependency must be compatible with
redistributing this project under MIT.

Reviewed for **v0.1.0** on 2026-08-05, against the versions resolved at that
time. Re-run the review when adding a dependency or bumping a major version, and
update this file.

## Runtime dependencies

| Package | Version reviewed | Licence | MIT-compatible | Why it is here |
|---|---|---|---|---|
| [`oci`](https://github.com/oracle/oci-python-sdk) | 2.184.0 | UPL-1.0 **or** Apache-2.0 (dual) | Yes | Oracle's official SDK. The only supported way to reach the Compute, Identity, Networking, and Block Storage APIs |
| [`typer`](https://github.com/fastapi/typer) | 0.27.1 | MIT | Yes | CLI argument parsing and help generation |
| [`rich`](https://github.com/Textualize/rich) | 15.0.0 | MIT | Yes | Console tables and colour for `doctor` and `--dry-run` |
| [`pydantic`](https://github.com/pydantic/pydantic) | 2.13.4 | MIT | Yes | Config validation, so a malformed `config.toml` fails at load with a precise message |
| [`structlog`](https://github.com/hynek/structlog) | 26.1.0 | MIT **or** Apache-2.0 (dual) | Yes | The JSONL audit trail |
| [`filelock`](https://github.com/tox-dev/filelock) | 3.32.2 | Unlicense **or** MIT | Yes | Cross-platform OS file lock for single-writer enforcement |
| [`httpx`](https://github.com/encode/httpx) | 0.28.1 | BSD-3-Clause | Yes | The optional webhook POST |

### Notes on the dual-licensed ones

- **`oci`** is offered under the Universal Permissive License 1.0 **or** Apache
  License 2.0, at the recipient's option. UPL-1.0 is an OSI-approved permissive
  licence and is MIT-compatible; Apache-2.0 is as well. Either option works.
- **`structlog`** is MIT or Apache-2.0. Take MIT.
- **`filelock`** is dedicated to the public domain under the Unlicense, with MIT
  as a fallback for jurisdictions that do not recognise public-domain
  dedication.

### Transitive dependencies

The `oci` SDK pulls in `cryptography` (Apache-2.0 or BSD-3-Clause), `pyOpenSSL`
(Apache-2.0), `PyJWT` (MIT), `python-dateutil` (Apache-2.0 or BSD-3-Clause),
`pytz` (MIT), `six` (MIT), `urllib3` (MIT), and `certifi` (MPL-2.0). Typer pulls
in `click` (BSD-3-Clause) and `shellingham` (ISC). Rich pulls in `pygments`
(BSD-2-Clause) and `markdown-it-py` (MIT). httpx pulls in `httpcore`, `h11`,
`anyio`, `idna`, and `sniffio` — all BSD-3-Clause or MIT.

All are permissive and MIT-compatible. `certifi` is MPL-2.0, which is file-level
copyleft: it imposes no obligation on this project because `certifi` is used
unmodified as a separate distributed package.

## Development dependencies

Not redistributed, so their licences do not affect this project's licence. Listed
for completeness.

| Package | Licence |
|---|---|
| `pytest` | MIT |
| `pytest-cov` | MIT |
| `ruff` | MIT |
| `mypy` | MIT |
| `build` | MIT |
| `twine` | Apache-2.0 |
| `hatchling` (build backend) | MIT |

## Policy

**Acceptable:** MIT, BSD (2- or 3-clause), Apache-2.0, ISC, UPL-1.0, Unlicense,
PSF, and MPL-2.0 for unmodified separately-distributed packages.

**Not acceptable:** GPL, LGPL, AGPL, SSPL, BUSL, Commons Clause, or any licence
with a field-of-use restriction, a non-commercial clause, or a copyleft
obligation that would extend to this project's source.

A dependency under a non-acceptable licence will not be merged. A dependency
whose licence *changes* to a non-acceptable one must be replaced or vendored
under the old terms.

## Regenerating this review

```bash
make install
.venv/bin/python -m pip install pip-licenses
.venv/bin/pip-licenses --format=markdown --with-urls --with-description
```

`pip-licenses` is not a project dependency; install it ad hoc when doing a
review. Confirm anything it reports as `UNKNOWN` by reading the package's own
`LICENSE` file — its metadata parsing is not authoritative.
