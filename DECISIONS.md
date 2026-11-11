# Decisions

## 2026-11-11: Follow the latest stable OpenNebula tag (AI)

Target `release-7.4.1` for the `7.4.1` development package while retaining the
7.0 profile. The `one-7.4` branch has only version-marker changes after that tag
in the reviewed interface paths and identifies itself as unreleased 7.4.2.
Do not describe maintenance-branch or local fixture coverage as live acceptance.

Keep PyONE `>=7.3.80,<7.5`: PyPI still publishes 7.3.80 as its latest version,
and the stable 7.4.1 tag leaves its Python runtime and object schemas unchanged.

Keep the existing `image restore` acknowledgement shape while correcting its
wire arguments. Resource IDs returned by the upstream restore API remain
available through `raw call`; richer typed restore results are separate work.
