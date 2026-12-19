# Federation renderer tests

Renderer tests use a temporary executable that forwards to the test interpreter. This keeps
the interpreter selected by the test independent of the host Python installation's directory
permissions. The renderer still checks that executable with the normal trust rules, and the
rendered launch tests execute the launcher and check that it rejects an untrusted target.

Run the worker and path tests with:

```sh
uv run --locked pytest -q tests/test_federation_worker.py tests/test_paths.py
```

The Homebrew ownership case requires macOS admin-group membership.
