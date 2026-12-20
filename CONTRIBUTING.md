# Contributing to CRAFT Archive

Start with the [local example](README.md#try-the-pilot). Describe a fictional set of files, what may be read or changed and what should stay untouched.

Include at least one decision that needs human confirmation, such as a destination conflict. Check the example without scanning a live directory.

## Check the pilot

From the repository root, use Python 3.10 or later on a private local filesystem with hard links. The tests use the standard library. Run them on Windows and Linux.

PowerShell:

```powershell
$env:PYTHONPATH = "src"
python -B -m unittest discover -s tests
```

Linux:

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests
```

For packaging, use a disposable checkout and an isolated Python environment. Run `python -m pip wheel --no-deps .` and install the resulting wheel in a fresh environment. Run `python -B -m craft_archive.demo` outside the checkout with no source path override. Check the [pilot guide](docs/PILOT.md) for the expected result.

## Propose a change

1. Check [existing issues](https://github.com/gecompat/CRAFT_Archive/issues) for related work. Use a public issue for ordinary questions or proposals. Follow [SECURITY.md](SECURITY.md) for anything sensitive.
2. Read the [technical and documentation rules](AGENTS.md). Use a focused branch, write in English and use fictional data. Keep credentials, private paths, raw logs and real documents out of the entire submission, including commit metadata.
3. Review the diff, follow the changed links and try any runnable examples. Open a pull request describing the user-visible effect, checks performed and remaining limitations.

Only submit material you have the right to contribute under the [Apache License 2.0](LICENSE). Identify third-party sources and their terms before proposing their inclusion.
