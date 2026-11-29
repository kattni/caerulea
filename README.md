# caerulea

An asyncio Bluetooth Low Energy central library. Work in progress.

caerulea has backends for:

- Android
- iOS and macOS (CoreBluetooth)
- Linux (BlueZ)
- Windows (WinRT)

## Installation

```console
$ python -m pip install caerulea
```

caerulea requires Python 3.11 or newer.

## Development

Create a virtual environment, then install caerulea in editable mode with its
development tools:

```console
$ python -m pip install -U pip
$ python -m pip install --group dev -e .
$ pre-commit install
```

Run the test suite with tox:

```console
$ tox -m test
```

Every pull request needs a change note in the `changes` directory, named
`<PR number>.<type>.md`, where `<type>` is one of `feature`, `bugfix`,
`removal`, `doc` or `misc`.

### Releasing

1. Compile the change notes into `CHANGELOG.md`, and commit the result:

   ```console
   $ tox -e towncrier -- build --version <version>
   ```

2. Tag the release, and push the tag:

   ```console
   $ git tag v<version>
   $ git push origin v<version>
   ```

   CI builds and tests the package, uploads it to Test PyPI, and creates a draft
   GitHub release.

3. Publish the draft release on GitHub. This uploads the package to PyPI.
