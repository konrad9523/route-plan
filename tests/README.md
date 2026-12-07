# Tests

Lightweight structural checks that run without the 1.86 GiB road database:

- required frontend/API/planning files exist;
- API entry imports `src.path_planning.navigation_server`;
- large data/runtime directories are not present in source;
- docs and data manifests are present.

Run:

```bat
python -m unittest discover -s tests -v
```
