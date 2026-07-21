# desc-work

DESC analysis work on Rubin Observatory data, organized by topic.

## Structure

- `coadd/` — Tracing coadded catalog objects back to their individual input
  images and focal-plane positions (DP1 / LSSTComCam).
- `common/` — Shared utility functions used across topics.

Each topic directory holds notebooks (`.ipynb`) directly, plus an `output/`
subdirectory (gitignored) for generated files.

## Environment

Notebooks are written to run on the **Rubin Science Platform** (USDF or IDF
Notebook aspect), where the LSST Science Pipelines stack and the DP1 Butler
repository are available. They are not expected to run against a local
laptop Python environment.

Clone on the RSP with:

```bash
git clone git@github.com:aaronroodman/desc-work.git
```
